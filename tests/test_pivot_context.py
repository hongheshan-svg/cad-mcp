import asyncio
import hashlib

import pytest

from cadmcp.gateway import server
from cadmcp.ir.assembly_resolve import translate
from cadmcp.learn.bench_export import _roundtrip
from cadmcp.learn.step_pair import _bounds, _mounted
from test_guide_travel import box


@pytest.fixture
def context(svc, monkeypatch):
    pytest.importorskip("OCP")
    monkeypatch.setattr(server, "_svc", svc)
    svc.change_begin("Context")

    def write(name, parts):
        _, data = _roundtrip(parts)
        path = svc._session().work/(name+".step")
        path.write_bytes(data)
        return dict(file=str(path), sha256=hashlib.sha256(data).hexdigest())

    def make(obstacle, *, same_bounds=False):
        moving = box(9, -1, 0, 2, 2, 2)
        base = box(-4, 0, 0, 2, 2, 2)
        original = dict(base=base, arm=moving)
        revised = dict(arm=moving, base=box(-4, 0, 0, 2, 2, 3))
        if same_bounds:
            from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
            from cadmcp.learn.channel_export import _solid

            base = _solid(BRepAlgoAPI_Cut(base, box(-4.5, .5, -1, 1, 1, 4)).Shape())
        host = {k: _mounted(s, translate(-25, 0, 0)[:3]) for k, s in
                dict(arm=moving, outside=obstacle, base=base).items()}
        return dict(host=write("Host", host), world_from_host=translate(25, 0, 0)[:3], host_count=3,
                    original=write("Original", original), original_bounds_mm={k: _bounds(v) for k, v in original.items()},
                    motion=dict(scene=write("Revised", revised), basis="trial", axis="Z",
                                bounds_mm={k: _bounds(v) for k, v in revised.items()},
                                groups=[dict(name="door", members=["arm"], turn_deg=90, pivot_mm=[0, 0, 0])],
                                clearance_mm=.2, loss_mm=.1))
    return make
