import hashlib

import pytest

from cadmcp.indexed_landing import PusherThread
from cadmcp.learn.pusher_thread import _rank, _receiver
from test_guide_travel import box
from test_landing_pusher import _probe


def config(**values):
    data = dict(basis="single start trial", joint="sleeve", rod_tip_mm=[17.5, .5, 1.5],
                nut_face_mm=19.75, nut_height_mm=1.5, major_mm=1.2, lead_mm=1.,
                external_mm=7., tip_loss_mm=.1, tap_depth_mm=5.5, travel_error_mm=.1, max_turns=6)
    return PusherThread(**dict(data, **values))


def sleeve(*, through=False, drill=False, pilot=False):
    pytest.importorskip("OCP")
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCone, BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt
    from cadmcp.learn.bench_export import _roundtrip

    def axis(x):
        return gp_Ax2(gp_Pnt(x, .5, 1.5), gp_Dir(-1, 0, 0))

    shape = box(10.5, -1, .5, 8, 3, 2)
    cutter = BRepPrimAPI_MakeCylinder(axis(19.5), .5, 10 if through else 7).Shape()
    shape = BRepAlgoAPI_Cut(shape, cutter).Shape()
    if drill:
        shape = BRepAlgoAPI_Cut(shape, BRepPrimAPI_MakeCone(axis(12.5), .5, 0., .32).Shape()).Shape()
    if pilot:
        shape = BRepAlgoAPI_Cut(shape, BRepPrimAPI_MakeCylinder(axis(13.), .1, 3.).Shape()).Shape()
    return _roundtrip({"sleeve": shape})[1]


def setup_trial(tmp_path, monkeypatch, **kw):
    spec, run = _probe(tmp_path, monkeypatch)
    source = spec["pusher"]["parts"]["sleeve"]["source"]
    step = sleeve()
    (tmp_path/"sleeve.step").write_bytes(step)
    source["sha256"] = hashlib.sha256(step).hexdigest()
    spec["pusher"]["thread"] = config(**kw).model_dump(mode="json")
    return spec, run


def test_adjust_keep_port_orientation_and_readback(tmp_path, monkeypatch):
    spec, run = setup_trial(tmp_path, monkeypatch)
    outcome = run()
    assert outcome["ok"], outcome
    report = outcome["landing"]
    assert report["trial_frame"] == "adjusted"
    r = report["thread"]
    assert not r["thread_engagement_verified"] and not r["nut_contact_verified"]
    assert r["setback_lower_exclusive_mm"] == pytest.approx(1.6, abs=2e-5)
    assert r["reach_upper_exclusive_mm"] == pytest.approx(2.9, abs=2e-5)
    assert r["receiver"]["straight_depth_mm"] == pytest.approx(6.)
    trial = r["trial"]
    assert trial["turns"] == 2 and trial["insertion_mm"] == pytest.approx(3)
    assert trial["offset_mm"] == pytest.approx([2, 0, 0])
    assert trial["nut_offset_mm"] == pytest.approx([.75, 0, 0])
    end, = report["trials"]
    assert end["pusher"]["stop_stroke_mm"] == pytest.approx(8)
    slot, = [s for s in end["pusher"]["at_limit_immobile"] if s["member"] == "sleeve"]
    assert slot["gap_mm"] == pytest.approx(.5)
    assert not end["motion_authorized"]
    assert end["diagnostic"]["pusher"]["local_pairs_rechecked"]


def test_no_shared_whole_turn_keeps_saved_diagnostic(tmp_path, monkeypatch):
    _, run = setup_trial(tmp_path, monkeypatch, lead_mm=1.5)
    report = run()["landing"]
    assert report["trial_frame"] == "saved"
    assert report["thread"]["trial"] is None
    assert "other_contact_immobile" in report["trials"][0]["issues"]


@pytest.mark.parametrize("change", [dict(rod_tip_mm=[17.5, .51, 1.5]), dict(tap_depth_mm=7.),
                                    dict(major_mm=1.), dict(nut_face_mm=18.)])
def test_do_not_invent_receiver(tmp_path, monkeypatch, change):
    _, run = setup_trial(tmp_path, monkeypatch, **change)
    assert not run()["ok"]


@pytest.mark.parametrize("mode", ["through", "pilot", "drill"])
def test_demand_material_behind_bore(mode):
    from cadmcp.learn.step_pair import _read

    solid = _read(sleeve(**{mode: True}))
    if mode == "drill":
        r = _receiver(config(), solid, (-1., 0., 0.))
        assert r["solid_disc_mm"][0] >= 6.32
    else:
        with pytest.raises(ValueError, match="no solid disc"):
            _receiver(config(), solid, (-1., 0., 0.))


def test_retreat_behind_original_position_and_end_reserves():
    geom = dict(original_insertion_mm=1., original_nut_gap_mm=1.25)
    rows, trial = _rank(config(), geom, 1.6, 5., 2.)
    assert trial is None and "retreat" in rows[2]["issues"]
    assert {"tap", "rod"} <= set(rows[5]["issues"])
