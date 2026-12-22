import pytest

from cadmcp.learn import step_change as sc
from test_guide_travel import box

pytest.importorskip("OCP")


def test_common_reference_balance_cannot_approve_missing_or_extra_stock():
    before = box(10, 20, 30, 6, 5, 3)
    after = box(10, 20, 30, 5, 5, 3)
    tool = box(15, 19, 29, 4, 7, 5)
    proof = sc._removal_balance(before, after, 15., tool=tool)
    assert proof["center_mm"] == pytest.approx([13, 22.5, 31.5])
    assert len(proof["checks"]) == 3 and proof["spread_mm3"] < 1e-5
    with pytest.raises(ValueError, match="inconsistent projected"):
        sc._removal_balance(before, after, 15.001)
    with pytest.raises(ValueError, match="pure material"):
        sc._removal_balance(after, before, 15.)
    with pytest.raises(ValueError, match="tool intersection"):
        sc._removal_balance(before, after, 15., tool=box(9, 19, 29, 2, 7, 5))


def test_all_three_projections_must_agree(monkeypatch):
    before, after = box(0, 0, 0, 10, 10, 10), box(0, 0, 0, 9, 10, 10)
    measure = sc._projected_mass

    def drift(shape, plane):
        bias = .0002 if shape is before and plane.Axis().Direction().Z() > .99 else 0.
        return measure(shape, plane)+bias

    monkeypatch.setattr(sc, "_projected_mass", drift)
    with pytest.raises(ValueError, match="inconsistent projected"):
        sc._removal_balance(before, after, 100.)


def test_only_verified_removal_replay_retries_at_fixed_datum(monkeypatch):
    from cadmcp.step_change import MaterialEdit
    from cadmcp.learn.channel_export import _solid
    before = _solid(box(0, 0, 0, 10, 10, 10))
    edit = MaterialEdit(name="trim", operation="remove",
                        tool=dict(shape="box", lower_mm=(9, -1, -1), upper_mm=(12, 12, 12)))
    measure = sc._volume
    monkeypatch.setattr(sc, "_volume", lambda s: measure(s)+(.0002 if s is before else 0.))
    after, history = sc._replay(before, [edit])
    assert history[0]["balance"]["spread_mm3"] < 1e-5
    assert history[0]["volume_delta_mm3"] == pytest.approx(-100.)
    with pytest.raises(ValueError, match="inconsistent STEP"):
        sc._difference(before, after)
    result = sc._difference(before, after, replayed_cut=True)
    assert not result["same_solid"] and result["volume_delta_mm3"] == pytest.approx(-100.)
