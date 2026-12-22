from types import SimpleNamespace as NS

import pytest

from cadmcp.turned_evidence import ExternalThread
from cadmcp.turned_revision import compare_revision, _phrase_checks


@pytest.mark.parametrize("phrase", ["", " ", "0.5", "0\n"])
def test_only_prior_text_can_be_tracked(phrase):
    with pytest.raises(ValueError, match="phrase_not_in_previous"):
        _phrase_checks([phrase], ["压装余量0.2"], [])


def review(monkeypatch, *, offset=0., part="nutA0", pitch="1.5", note="先装旧版件", replay=True):
    pytest.importorskip("OCP")
    from cadmcp.learn.port_body import _turned

    def place(source, data):
        shape = _turned((0, 0, 0), (1, 0, 0), [(0, 8), (source, 8)])
        return shape, [], str(source)

    monkeypatch.setattr("cadmcp.learn.port_envelope._placed_source", place)
    monkeypatch.setattr("cadmcp.turned_revision._purchase_lines",
                        lambda req, pdf, *args: ["先装旧版件", "M16x"+pitch] if pdf == b"old" else ["先", "装新版件"])
    prior = NS(revision="A0", drawing=NS(part_no=part, title="nut"), expected_sha256="old", material="steel")
    prev = NS(source=10, overtravel_mm=[], notes=[note], alignment_basis="X0", purchase=prior, check_phrases=["先装", "旧版件"])
    evidence = NS(revision="A1", notes=["先装新版件"], material="steel", expected_sha256="current",
                  external_thread=ExternalThread(diameter_mm=16, pitch_mm=1.5))
    shaft = dict(x_start_mm=0, axis_y_mm=0, axis_z_mm=0)
    plan = dict(status="offline_replayed" if replay else "withheld",
                profiles=dict(outer=[(0, 8), (10, 8)], bores=[], flats=[]))
    link = dict(referenced_parts=["nutA0"])
    drawing = dict(status="review_only", rows=[("外圆", "X", 0, 0, 17, 16, 16)],
                   mating_fit=dict(insertion=dict(neighbor=dict(thread_companion=link))))
    return compare_revision(prev, b"", b"old", dict(shaft=dict(shaft, axis_z_mm=offset)), plan,
                            17, b"", dict(shaft=shaft, drawing=drawing),
                            NS(part_no="nutA1", title="nut"), evidence, b"new")


def test_same_pitch_only(monkeypatch):
    result = review(monkeypatch)
    assert result["companion_references_previous"]
    assert not result["substitution_verified"] and not result["production_release"]
    assert result["length_change_mm"] == 7
    assert result["volume"]["added_mm3"] == pytest.approx(64*7*3.14159265)
    assert result["volume"]["removed_mm3"] == pytest.approx(0)
    assert [r["found_in_current_page_text"] for r in result["phrase_checks"]] == [True, False]


@pytest.mark.parametrize("changes,reason", [
    (dict(part="rodA0"), "family"), (dict(part="nutA2"), "suffix"),
    (dict(offset=0.1), "datum"), (dict(note="wrong"), "notes"),
    (dict(pitch="2"), "thread"), (dict(replay=False), "replay")])
def test_no_unverified_comparison(monkeypatch, changes, reason):
    with pytest.raises(ValueError, match=reason):
        review(monkeypatch, **changes)
