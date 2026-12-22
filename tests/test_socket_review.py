import asyncio
import base64
import hashlib
from pathlib import Path

import pytest

from cadmcp.beam_hook import socket_catalog
from cadmcp.design_workflow import plan_workflow
from cadmcp.errors import CadError
from cadmcp.gateway.checked_build import CheckedBuild, build_checked
from cadmcp.gateway.server import init
from cadmcp.learn.socket_head import catalog_step, socket_head
from cadmcp.learn.socket_review import _diagnose, inspect
from test_socket_profile import _step
from test_socket_trials import CODE, assembly, begin, fake

pytest.importorskip("OCP")


def sample(svc, tmp_path, **change):
    svc.policy.read_allow.append(tmp_path)
    item, socket = socket_catalog(svc.library, CODE)
    data = catalog_step(item, dict(socket, **change))
    path = tmp_path/"unrelated-name.STP"
    path.write_bytes(data)
    return dict(file=str(path), sha256=hashlib.sha256(data).hexdigest())


def test_mcp_auto_matches_geometry_and_exports_after_replay(svc, tmp_path):
    api = init(svc)
    source = sample(svc, tmp_path)
    result = asyncio.run(api.call_tool("cad_inspect_socket_step", dict(source=source, export_step=True)))
    report = result.structured_content
    assert report["ok"] and report["trial_geometry_ok"]
    assert report["matched_codes"] == [CODE] and report["source_sha256"] == source["sha256"]
    assert report["replay"]["same_solid"] and not report["thread_verified"]
    assert not report["purchase_authorized"] and not report["production_release"]
    output = report["replay_step"]
    assert hashlib.sha256(base64.b64decode(output["step_base64"])).hexdigest() == output["sha256"]
    for activity in ("beam-hook", "socket-catalog"):
        tools = plan_workflow([], svc.library, activities=[activity])["activities"]["suggested_tools"]
        assert "cad_inspect_socket_step" in tools


def test_mouth_and_hidden_bottom_are_diagnosed_separately(svc):
    _, socket = socket_catalog(svc.library, CODE)
    a = socket_head(6, 16, 10, 6, **socket)
    b = socket_head(6, 16, 10, 6, **socket, bottom="relieved")
    report = _diagnose(a, b, dict(head_height=6, length=16, head_diameter=10, **socket))
    assert report["diagnostic_only"] and report["mouth"]["same_solid"]
    assert report["bottom_and_shank"]["removed"]["count"] == 6
    actual = inspect(_step(b), svc.library, CODE)
    assert actual["profile"]["bottom"] == "relieved" and not actual["trial_geometry_ok"]
    assert actual["candidates"][CODE]["status"] == "profile_mismatch"


def test_auxiliary_face_blocks_binding_even_if_solid_matches(svc):
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeFace
    from OCP.gp import gp_Dir, gp_Pln, gp_Pnt

    _, socket = socket_catalog(svc.library, CODE)
    plane = gp_Pln(gp_Pnt(1, 1, 20), gp_Dir(0, 0, 1))
    face = BRepBuilderAPI_MakeFace(plane, -20, 20, -20, 20).Face()
    result = inspect(_step(socket_head(6, 16, 10, 6, **socket), face), svc.library, CODE, export_step=True)
    assert result["matched_codes"] == [CODE] and "auxiliary_geometry" in result["holds"]
    assert "replay_step" not in result and not result["trial_geometry_ok"]


@pytest.mark.parametrize("fault", ["depth", "digest", "missing_second", "file_changed", None])
def test_bind_reference_to_native_batch(svc, tmp_path, monkeypatch, fault):
    session = begin(svc)
    calls = fake(svc, monkeypatch)
    source = sample(svc, tmp_path, **({"key_depth": 2.9} if fault == "depth" else {}))
    if fault == "digest":
        source["sha256"] = "0"*64
    steps = [dict(assembly(), socket_sources={CODE: source})]
    if fault == "missing_second":
        steps.append(assembly("Rear"))
    if fault == "file_changed":
        original = svc._build

        def swap(*args, **kwargs):
            result = original(*args, **kwargs)
            Path(source["file"]).write_bytes(b"newer revision")
            return result

        monkeypatch.setattr(svc, "_build", swap)
    req = CheckedBuild(change_id=session, steps=steps, dry_run=False)
    if not fault:
        result = build_checked(svc, req)
        proof = result["steps"][0]["socket_trials"][CODE]["reference"]
        assert proof["sha256"] == source["sha256"] and proof["same_solid"]
        assert calls == [CODE]
        return
    with pytest.raises(CadError) as err:
        build_checked(svc, req)
    if fault == "file_changed":
        assert calls == [CODE] and err.value.details["rolled_back"] and not svc._models()
        assert "digest changed" in err.value.message
    else:
        assert not calls and err.value.details["phase"] == "preflight"
    assert not list(svc._session().work.iterdir())


def test_unbound_reference_is_not_ignored():
    with pytest.raises(ValueError, match="socket_sources"):
        CheckedBuild(change_id="x", steps=[dict(assembly(), socket_sources={
            "other": dict(file="ref.step", sha256="0"*64)})])
