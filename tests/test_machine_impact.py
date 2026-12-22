"""Model identity, occurrence routing and drawing history in a full machine tree."""
import json

import pytest

from cadmcp.machine_impact import impact


def row(path, model, config="normal", **fields):
    return dict(path=path, model=model, kind="assembly" if model.endswith(".asm") else "part",
                configuration=config, sha256="a"*64, number="", drawings=[]) | fields


ROOT = row([], "project.asm")
A, B = row(["A"], "left.asm"), row(["B"], "right.asm")
P = row(["A", "mount"], "stock/pin.prt", number="M01")
Q = row(["B", "mount"], "stock/pin.prt", number="M01")
D = dict(file="sheets/pin.pdf", sha256="b"*64)


def test_unordered_occurrences_and_sheet_order_have_no_effect():
    drawings = [D, dict(file="a.pdf", sha256="c"*64)]
    reg = [ROOT, A, dict(P, drawings=drawings)]
    other = [dict(P, drawings=drawings[::-1], model="stock\\pin.prt"), ROOT, A]
    r = impact(reg, other)
    assert not r["changed"] and not r["bom_review_required"]
    assert not r["pose_verified"] and not r["production_release"]
    assert r["changes"] == [] and r["replacements"] == []
    assert r["affected_stations"] == dict(before=[], after=[])


def test_reused_leaf_change_propagates_to_every_station_and_parent():
    tree = [ROOT, A, B]
    for station in ("A", "B"):
        tree += [row([station, "gear"], "gear.asm"),
                 row([station, "gear", "pin"], "pin.prt", drawings=[D])]
    new = [dict(v, sha256="d"*64, number="R1", drawings=[dict(D, sha256="f"*64)])
           if v["kind"] == "part" else v for v in tree]
    r = impact(tree, new)
    json.dumps(r)
    item, = r["changes"]
    assert item["reasons"] == ["sha256", "number", "drawings"]
    assert item["before"]["count"] == 2
    assert item["after"]["paths"] == [["A", "gear", "pin"], ["B", "gear", "pin"]]
    assert r["affected_stations"] == dict(before=["A", "B"], after=["A", "B"])
    for side in ("before", "after"):
        assert [a["path"] for a in r["affected_assemblies"][side]] == [
            [], ["A"], ["A", "gear"], ["B"], ["B", "gear"]]
    assert r["bom_review_required"]


@pytest.mark.parametrize("change", [dict(configuration="short"), dict(model="vendor/pin.prt")])
def test_same_number_and_digest_cannot_hide_a_replacement(change):
    result = impact([ROOT, A, P], [ROOT, A, P | change])
    assert sorted(item["reasons"] for item in result["changes"]) == [["added"], ["removed"]]
    replacement, = result["replacements"]
    assert replacement["path"] == ["A", "mount"]
    assert replacement["before"] != replacement["after"]


def test_identical_quantity_can_move_between_stations():
    r = impact([ROOT, A, B, P], [ROOT, A, B, Q])
    item, = r["changes"]
    assert item["reasons"] == ["paths"]
    assert r["affected_stations"] == dict(before=["A"], after=["B"])
    assert not r["replacements"]
    removed = impact([ROOT, A, B, P, Q], [ROOT, A, B, Q])["changes"][0]
    assert removed["reasons"] == ["count", "paths"]
    assert removed["before"]["count"] == 2 and removed["after"]["count"] == 1


def test_two_configurations_sharing_a_file_swap_without_a_quantity_change():
    left, right = P, dict(Q, configuration="short")
    r = impact([ROOT, A, B, left, right],
               [ROOT, A, B, dict(right, path=P["path"]), dict(left, path=Q["path"])])
    assert len(r["replacements"]) == len(r["changes"]) == 2
    assert all(item["reasons"] == ["paths"] for item in r["changes"])


@pytest.mark.parametrize("bad", [
    [], [A], [dict(ROOT, kind="part")], [ROOT, P], [ROOT, A, A],
    [ROOT, A, P, row(["A", "mount", "bad"], "bad.prt")],
    [ROOT, A, row(["A", "loop"], "project.asm")],
    [ROOT, A, dict(P, sha256="wrong")], [ROOT, A, dict(P, model="../external.prt")],
    [ROOT, A, P, B, dict(Q, number="other")],
    [ROOT, A, P, B, dict(Q, configuration="other", sha256="b"*64)],
    [ROOT, A, dict(P, drawings=[D, D])],
    [ROOT, A, dict(P, drawings=[D]), B, dict(Q, drawings=[dict(D, sha256="c"*64)])],
])
def test_incomplete_or_contradictory_input_rejected_on_either_side(bad):
    for old, new in ((bad, [ROOT]), ([ROOT], bad)):
        with pytest.raises(ValueError):
            impact(old, new)
