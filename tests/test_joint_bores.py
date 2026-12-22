import asyncio
import hashlib

import pytest

from cadmcp.learn.joint_bores import inspect_joint
from test_pusher_thread import sleeve


@pytest.mark.parametrize("mode,status", [("through", "all_rays_open"), ("drill", "all_rays_blocked"),
                                         ("pilot", "all_rays_blocked")])
def test_probe_is_not_a_blind_hole_certificate(mode, status):
    raw = sleeve(**{mode: True})
    r = inspect_joint(raw)
    assert r["solid_input"] and not r["sheet_count"]
    bore, = [b for b in r["bores"] if b["diameter_mm"] == 1.]
    assert bore["axis"] == "X" and bore["probes"]["status"] == status
    assert not r["thread_confirmed"] and not r["production_release"]


def test_duplicate_paths_are_checked_individually(tmp_path, svc, monkeypatch):
    from cadmcp.gateway.server import init
    from cadmcp.learn import joint_bores

    api = init(svc)
    raw = sleeve(through=True)
    calls = []

    def inspect(data):
        calls.append(1)
        return inspect_joint(data)

    monkeypatch.setattr(joint_bores, "inspect_joint", inspect)
    paths = [tmp_path/"ws"/f"input{i}.step" for i in range(2)]
    paths[0].parent.mkdir(exist_ok=True)
    for path in paths:
        path.write_bytes(raw)
    refs = [dict(file=str(f), sha256=hashlib.sha256(raw).hexdigest()) for f in paths]

    async def run():
        plan = await api.call_tool("cad_plan_workflow", dict(specs=[], activities=["pusher-joint"]))
        assert "cad_inspect_joint_bores" in plan.structured_content["activities"]["suggested_tools"]
        review = await api.call_tool("cad_get_workflow", dict(topics=plan.structured_content["topics"]))
        assert "at_limit_immobile" in str(review.structured_content)
        assert "cad_inspect_joint_bores" in str(review.structured_content)
        result = await api.call_tool("cad_inspect_joint_bores", dict(sources=refs))
        row, = result.structured_content["unique"]
        assert calls == [1] and row["source_indices"] == [0, 1]
        paths[1].write_bytes(b"changed")
        err = await api.call_tool("cad_inspect_joint_bores", dict(sources=refs))
        assert "error" in err.structured_content
    asyncio.run(run())


def test_unsupported_multi_shell_is_not_merged():
    pytest.importorskip("OCP")
    from cadmcp.learn.bench_export import _roundtrip
    from test_guide_travel import box

    raw = _roundtrip({"A": box(0, 0, 0, 2, 2, 2), "B": box(5, 0, 0, 2, 2, 2)})[1]
    with pytest.raises(ValueError, match="closed shell"):
        inspect_joint(raw)
