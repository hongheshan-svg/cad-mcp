import asyncio
import hashlib
from io import BytesIO
import json
import subprocess
import sys

import pytest

from cadmcp.gateway import server, step_review
from cadmcp.gateway.service import CadService


def _sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _scene(tmp_path, monkeypatch, data=b"test"):
    svc = CadService.from_config(None, workspace_root=str(tmp_path / "workspace"))
    monkeypatch.setattr(server, "_svc", svc)
    folder = tmp_path / "零件"
    folder.mkdir()
    part = folder / "板.STEP"
    part.write_bytes(data)
    parts = [dict(id=key, file=part.name, sha256=_sha(part),
                  pose=[[1, 0, 0, x], [0, 1, 0, 0], [0, 0, 1, 0]])
             for key, x in (("base", 0), ("moving", 9))]
    site = dict(tap="base", plate="moving", entry_mm=[10, 5, 5], inward=[-1, 0, 0],
                drill_diameter_mm=2, drill_depth_mm=4, clearance_diameter_mm=3, web_mm=10,
                hole_type="plain")
    manifest = folder / "scene.json"
    manifest.write_text(json.dumps(dict(parts=parts, sites=[site], moving="moving",
                                        withdrawal_mm=[10, 0, 0]), ensure_ascii=False), "utf-8-sig")
    return svc, manifest, part


def _call(path, **overrides):
    args = dict(manifest=str(path), expected_sha256=_sha(path))
    reply = asyncio.run(server.mcp.call_tool("cad_check_step_scene", args | overrides))
    return reply.structured_content


def test_scene_tool_checks_all_paths_and_hashes_before_start(tmp_path, monkeypatch):
    svc, path, part = _scene(tmp_path, monkeypatch)
    tool = next(t for t in asyncio.run(server.mcp.list_tools()) if t.name == "cad_check_step_scene")
    assert tool.annotations.read_only_hint and not tool.input_schema["properties"]["full"]["default"]
    monkeypatch.setattr(step_review.subprocess, "run", lambda *a, **kw: pytest.fail("unexpected worker"))
    assert _call(path)["error"]["code"] == "POLICY_DENIED"
    svc.policy.read_allow.append(path)
    assert _call(path, expected_sha256="0"*64)["error"]["code"] == "CHECKS_NOT_PASSED"
    assert _call(path)["error"]["code"] == "POLICY_DENIED"
    svc.policy.read_allow.append(part)
    part.write_bytes(b"changed")
    assert _call(path)["error"]["code"] == "CHECKS_NOT_PASSED"
    assert _call(path, manifest="relative.json")["error"]["code"] == "SPEC_INVALID"
    assert not svc.sessions


@pytest.mark.parametrize("failure,code", [("timeout", "CAD_TIMEOUT"), ("crash", "NATIVE_ERROR"),
                                           ("mismatch", "NATIVE_ERROR")])
def test_geometry_process_failures_do_not_become_results(tmp_path, monkeypatch, failure, code):
    svc, path, _ = _scene(tmp_path, monkeypatch)
    svc.policy.read_allow.append(path.parent)

    def fail(args, **kwargs):
        if failure == "timeout":
            raise subprocess.TimeoutExpired(args, kwargs["timeout"])
        return subprocess.CompletedProcess(args, int(failure == "crash"), stdout=b'{"ok":true}')

    monkeypatch.setattr(step_review.subprocess, "run", fail)
    assert _call(path)["error"]["code"] == code
    assert not svc.sessions


def test_worker_requires_geometry_dependency(tmp_path, monkeypatch):
    svc, path, _ = _scene(tmp_path, monkeypatch)
    svc.policy.read_allow.append(path.parent)
    request = step_review._request(svc.policy, str(path), _sha(path), False)

    def missing(*a, **kw):
        raise ImportError("OCP")

    monkeypatch.setattr(step_review, "check_scene", missing)
    assert step_review._worker(request)["error"]["code"] == "CAPABILITY_UNSUPPORTED"


def test_scene_worker_overlap_and_missing_holes(tmp_path, monkeypatch):
    pytest.importorskip("OCP")
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer

    writer = STEPControl_Writer()
    writer.Transfer(BRepPrimAPI_MakeBox(10., 10., 10.).Shape(), STEPControl_AsIs)
    stream = BytesIO()
    writer.WriteStream(stream)
    svc, path, part = _scene(tmp_path, monkeypatch, stream.getvalue())
    svc.policy.read_allow.append(path.parent)
    before = _sha(part)
    result = _call(path)
    assert result["ok"] and result["status"] == "review"
    assert result["manifest_sha256"] == _sha(path)
    assert not result["production_release"] and not result["native_executed"]
    assert result["overlaps"][0]["common_mm3"] == pytest.approx(100.)
    assert result["failed_sites"] == [0] and len(result["rim_issues"]) == 3
    assert "scene" not in result and result["counts"]["pairs"] == 1
    full = _call(path, full=True)
    assert full["pairs"] == result["overlaps"]
    assert full["scene"]["parts"][0]["sha256"] == before == _sha(part)
    assert not svc.sessions


def test_installed_program_runs_the_geometry_worker_itself(tmp_path, monkeypatch):
    """安装包里没有独立的 Python：子进程由程序自己带 step-worker 参数启动，不能再报“不支持”。"""
    from cadmcp import program
    from cadmcp.desktop import app

    exe = tmp_path / "CadMCP.exe"
    monkeypatch.setattr(program, "is_packaged", lambda: True)
    monkeypatch.setattr(program, "program_path", lambda: exe)
    monkeypatch.setattr(program.sys, "platform", "win32")
    assert program.step_worker_command() == [str(exe), "step-worker"]
    console = tmp_path / "cadmcp-cli.exe"
    console.write_bytes(b"")
    assert program.step_worker_command() == [str(console), "step-worker"]
    assert program.STEP_WORKER in app.CLI_COMMANDS  # 否则图形入口会去开窗口


def test_step_worker_command_line_answers_on_stdout(tmp_path, monkeypatch):
    pytest.importorskip("OCP")
    svc, path, _ = _scene(tmp_path, monkeypatch)
    svc.policy.read_allow.append(path.parent)
    request = step_review._request(svc.policy, str(path), _sha(path), False)
    run = subprocess.run([sys.executable, "-m", "cadmcp.cli", "step-worker"], input=json.dumps(request).encode(),
                         capture_output=True, timeout=180)
    reply = json.loads(run.stdout)
    assert run.returncode == 0 and reply["manifest_sha256"] == request["manifest_sha256"]
    assert reply["ok"] is False  # 场景里的 STEP 是假内容，要给出错误而不是崩溃
