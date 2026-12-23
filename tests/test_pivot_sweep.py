import asyncio
import hashlib
from itertools import product
import math

import pytest

from cadmcp.gateway import server
from cadmcp.learn.bench_export import _roundtrip
from cadmcp.learn.step_pair import _bounds
from cadmcp.pivot_sweep import PivotSweep, swept_box, transform
from test_guide_travel import box


@pytest.mark.parametrize("axis", range(3))
@pytest.mark.parametrize("rotation", [-171., 135.])
def test_envelope_contains_entire_off_center_arc(axis, rotation):
    b = ((-3., 2., 4.), (4., 5., 9.))
    pivot = (3., -7., 11.)
    (lo, hi), _ = swept_box(b, axis, pivot, (0., rotation))
    for i in range(181):
        matrix = transform(axis, pivot, rotation*i/180)
        for point in product(*zip(*b)):
            for j, row in enumerate(matrix):
                coordinate = sum(x*y for x, y in zip(row, (*point, 1.)))
                assert lo[j]-1e-9 <= coordinate <= hi[j]+1e-9


@pytest.fixture
def scene(svc, monkeypatch):
    pytest.importorskip("OCP")
    monkeypatch.setattr(server, "_svc", svc)
    svc.change_begin("Sweep")

    def make(x, y, *, independent=False, pair_budget=65, size=.4, angle=90.):
        bodies = dict(Panel=box(10-size/2, -size/2, 0, size, size, 2),
                      Post=box(x-size/2, y-size/2, .5, size, size, 1))
        _, raw = _roundtrip(bodies)
        path = svc._session().work/"swing.step"
        path.write_bytes(raw)
        groups = [dict(name="Left", members=["Panel"], pivot_mm=[0, 0, 0], turn_deg=angle)]
        if independent:
            groups.append(dict(name="Right", members=["Post"], pivot_mm=[x+5, y, 0], turn_deg=-90))
        req = PivotSweep(basis="bound", scene=dict(file=str(path), sha256=hashlib.sha256(raw).hexdigest()),
                         axis="Z", bounds_mm={k: _bounds(v) for k, v in bodies.items()}, groups=groups,
                         clearance_mm=.05, loss_mm=.01, pair_budget=pair_budget)
        return req, raw

    return make
