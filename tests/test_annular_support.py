import math

import anyio
import pytest

from cadmcp.annular_support import check_annular_support
from cadmcp.gateway.server import init


def sample():
    return dict(basis="synthetic lip", center_mm=[-4, 2], strip_y_mm=[-9.8, 13.8],
                inner_radius_mm=11, outer_radius_mm=12.5,
                recesses=[dict(basis="synthetic groove", depth_mm=.25,
                               points_mm=[[5, 6], [10, 6.5]])])


def test_edge_loss_and_connected_mark():
    r = check_annular_support(sample())
    assert r["status"] == "hold" and not r["production_release"]
    assert r["crossing_witnesses"] == 1 and r["witnesses"][0]["enters_lip"]
    assert not r["fits_strip"] and not r["fits_strip_by_translation"]
    assert r["best_centered_margin_mm"] == pytest.approx(-.7)
    assert r["annulus_mm2"] == pytest.approx(35.25*math.pi)
    assert r["flat_area_upper_bound_mm2"] == pytest.approx(102.998240)


@pytest.mark.parametrize("y,area", [(0, 1), (12.5, .5), (25, 0), (-28, 0)])
def test_signed_boundary_and_tangency(y, area):
    r = check_annular_support(dict(sample(), strip_y_mm=[-12.5, 12.5], center_mm=[-4, y], recesses=[]))
    assert r["fits_strip_by_translation"] and r["fits_strip"] == (y == 0)
    assert r["flat_area_upper_bound_mm2"] == pytest.approx(area*35.25*math.pi, abs=1e-10)


def test_do_not_join_independent_recesses_or_promote_edge_contact():
    paths = [dict(basis=str(i), depth_mm=.1, points_mm=[[-4+a, 2], [-4+b, 2]])
             for i, (a, b) in enumerate([(9, 11.8), (11.6, 14), (11, 12.5)])]
    r = check_annular_support(dict(sample(), recesses=paths))
    assert not r["crossing_witnesses"] and all(w["enters_lip"] for w in r["witnesses"])


@pytest.mark.parametrize("bad", [dict(inner_radius_mm=0), dict(outer_radius_mm=11),
                                 dict(strip_y_mm=[9, -9]), dict(center_mm=[0, math.inf])])
def test_bad_geometry(bad):
    with pytest.raises(ValueError):
        check_annular_support({**sample(), **bad})


def test_read_only_tool(svc):
    server = init(svc)

    async def run():
        reply = await server.call_tool("cad_check_annular_support", {"request": sample()})
        return reply.structured_content

    report = anyio.run(run)
    assert report["ok"] and report["crossing_witnesses"] == 1
