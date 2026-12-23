import hashlib

import pytest

from test_indexed_joint import case


def samples(length=40., od=11., pad=.9, height=3.9):
    cap = dict(length_mm=length, shank_mm=5., tip_chamfer_mm=.3, head_height_mm=5., head_diameter_mm=8.5)
    washer = dict(outer_mm=od, inner_mm=5.4, height_mm=pad)
    nut = dict(role="nut", bore_mm=5., envelope_mm=9.3,
               lands=[dict(center_mm=[z, 0., 0.], outer_mm=8.4, inner_mm=5.5) for z in (0., height)])
    return cap, washer, nut


def test_tilted_washer_and_eccentric_hole():
    pytest.importorskip("OCP")
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from cadmcp.learn.bench_export import _roundtrip
    from cadmcp.learn.channel_export import _solid
    from cadmcp.learn.fastener_step import measure_flat_washer
    from cadmcp.learn.step_access import _cylinder

    def ring(offset):
        axis = (0., .6, .8)
        outside = _cylinder((2., 3., 7.), axis, 5., 0., 1.)
        inside = _cylinder((2.+offset, 3., 7.), axis, 2.65, -1., 2.)
        return _roundtrip({"washer": _solid(BRepAlgoAPI_Cut(outside, inside).Shape())})[1]

    data = ring(0.)
    r = measure_flat_washer(data)
    assert r["sha256"] == hashlib.sha256(data).hexdigest()
    assert [r[k] for k in ("outer_mm", "inner_mm", "height_mm")] == pytest.approx([10., 5.3, 1.])
    with pytest.raises(ValueError):
        measure_flat_washer(ring(.1))


def catalog():
    def washer(d, source):
        return dict(basis=source, land_min_mm=12.9, od_max_mm=13.1, bore_min_mm=d-.1, bore_max_mm=d+.1,
                    relief_max_mm=5.6, runout_mm=.06, thickness_mm=1.2, thickness_error_mm=.12)

    end = dict(case()["fastening"]["nut"], height_mm=4.9)
    return dict(nominal_diameter_mm=5., pitch_mm=.8, basis="provisional family",
                washers={"A": washer(5.4, "first"), "B": washer(5.22, "second"), "C": washer(5.4, "copy")},
                nuts={"H": dict(nominal_diameter_mm=5., pitch_mm=.8, basis="high", end=end, thread_loss_mm=.8)})
