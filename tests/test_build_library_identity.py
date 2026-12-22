"""A lib: code alone does not identify the native input used by a new assembly."""
import json

import pytest

from cadmcp.adapters.solidworks.adapter import SolidWorksAdapter
from cadmcp.errors import CHECKS_NOT_PASSED, POLICY_DENIED, CadError
from cadmcp.gateway.build_retries import review_build_retries
from cadmcp.gateway.checked_build import CheckedBuild, build_checked
from test_checked_build import begin


def _request(svc, monkeypatch, tmp_path, ref="SHCS-M6x16"):
    change = begin(svc)
    adapter = svc._target().adapter
    root = tmp_path / "private_catalog"
    root.mkdir()
    svc.policy.read_allow.append(root)
    # Only borrow the filesystem lookups. The build remains entirely offline.
    monkeypatch.setattr(adapter, "library_root", str(root), raising=False)
    for attr in ("library_path", "has_library_item"):
        monkeypatch.setattr(adapter, attr, getattr(SolidWorksAdapter, attr).__get__(adapter))
    source = root / (ref.partition("?")[0]+".SLDPRT")
    item = dict(id="fastener", source="lib:"+ref, array=dict(count=2, step=[80, 0, 0]))
    spec = dict(kind="assembly", name="Carrier", part_no="AS1", title="Carrier", components=[item])
    request = CheckedBuild(change_id=change, dry_run=False, rehearse=True,
                           steps=[dict(spec=spec, expect=dict(bbox_mm=[20, 10, 7]))])
    size = [20, 10, 7]
    build = adapter.build_assembly

    def measured(*args):
        result = build(*args)
        result.measured.update(source="cad", bbox_mm=size.copy())
        return result

    monkeypatch.setattr(adapter, "build_assembly", measured)
    return request, source, size


@pytest.mark.parametrize("ref,placeholder", [("SHCS-M6x16", False), ("PRF-4040?L=250", False),
                                              ("SHCS-M6x16", True)])
def test_switched_native_library_source_cannot_verify_same_named_retry(svc, monkeypatch, tmp_path, ref, placeholder):
    request, source, size = _request(svc, monkeypatch, tmp_path, ref)
    if not placeholder:
        source.write_bytes(b"native revision A")
    size[0] = 21
    with pytest.raises(CadError, match="expectation failed"):
        build_checked(svc, request)
    size[0] = 20
    first = build_checked(svc, request)
    assert review_build_retries(svc, request.change_id)["status"] == "checks_verified"
    source.write_bytes(b"native revision B")
    second = build_checked(svc, request)
    review = review_build_retries(svc, request.change_id)
    assert review["status"] == "design_changed"
    assert first["report"]["design_sha256"] != second["report"]["design_sha256"]
    assert "private_catalog" not in json.dumps([first, second, review])


@pytest.mark.parametrize("action", ["replace", "disappear", "appear"])
def test_library_source_must_survive_until_batch_publication(svc, monkeypatch, tmp_path, action):
    request, source, _ = _request(svc, monkeypatch, tmp_path)
    request.rehearse = False
    if action != "appear":
        source.write_bytes(b"original")
    adapter = svc._target().adapter
    unload = adapter.unload_generated

    def change_library(paths):
        unload(paths)
        if action == "disappear":
            source.unlink(missing_ok=True)
        else:
            source.write_bytes(b"replacement")

    monkeypatch.setattr(adapter, "unload_generated", change_library)
    with pytest.raises(CadError, match="library input") as error:
        build_checked(svc, request)
    assert error.value.code == CHECKS_NOT_PASSED
    assert error.value.details["rolled_back"] and error.value.details["failed"]["name"] == "Carrier"
    assert error.value.details["failed"]["expectation"]["mismatch"] == ["bbox_mm"]
    assert not svc._models() and not list(svc._session().work.iterdir())
    if action == "disappear":
        assert not source.exists()
    else:
        assert source.read_bytes() == b"replacement"


def test_native_template_must_be_readable_without_exposing_its_path(svc, monkeypatch, tmp_path):
    request, source, _ = _request(svc, monkeypatch, tmp_path)
    source.write_bytes(b"private")
    svc.policy.read_allow.remove(source.parent)
    before = len(svc._session().checkpoints)
    with pytest.raises(CadError) as exc:
        build_checked(svc, request)
    assert exc.value.code == POLICY_DENIED and "private_catalog" not in str(exc.value)
    assert len(svc._session().checkpoints) == before and not svc._models()


def test_imported_socket_trial_does_not_consume_same_code_library_template(svc, monkeypatch):
    from test_socket_trials import assembly, fake

    request = CheckedBuild(change_id=begin(svc), dry_run=False, rehearse=True, steps=[assembly()])
    fake(svc, monkeypatch)
    monkeypatch.setattr(svc._target().adapter, "library_path", lambda code: pytest.fail("unused native template"))
    assert build_checked(svc, request)["rolled_back"]
